"""pysdrlib's DDC (csrc/pysdrlib_native/include/dsp/ddc.hpp): the engine, the receive queue it sits in front of, and a
device's rates through it (on the simulator)"""
import dataclasses
import threading

import numpy as np
import pytest

from pysdrlib import err, units
from pysdrlib.base import settings
from pysdrlib.base.caps import Range
from pysdrlib.base.lib import _samples
from pysdrlib.sim import Sim

Ddc = _samples.Ddc


def run(ddc, x, chunk=10_007):
    return np.concatenate([ddc.process(x[i:i + chunk]) for i in range(0, len(x), chunk)])


def fit(y, rate, freq, skip):
    """(amplitude, worst error) of `y` against a tone at `freq`, from sample `skip` on"""
    k = np.arange(skip, len(y))
    ref = np.exp(2j * np.pi * freq / rate * k)
    a = np.vdot(ref, y[skip:]) / len(k)
    return abs(a), float(np.max(np.abs(y[skip:] - a * ref)))


def settled(ddc):
    """Output samples from which the filters have filled"""
    return int(ddc.delay * ddc.out_rate / ddc.in_rate) + 64


class TestEngine:
    @pytest.mark.parametrize("real, fin, fout, shift, tone", [
        (True, 64e6, 2e6, 7.1e6, 7.3e6),           # the RX-888's
        (True, 64e6, 2e6, 7.1e6, 7.123456e6),      # tuned between bins: the mixer's part
        (True, 64e6, 48e3, 7.074e6, 7.075e6),      # two stages
        (True, 64e6, 2.4e6, 3e6, 3.5e6),           # a ratio of 3/80
        (False, 10e6, 1e6, -1.234e6, -1e6),        # complex, below 0 Hz
        (False, 10e6, 10e6, 1e6, 2e6),             # no decimation: the mixer alone
    ])
    def test_a_tone_comes_out_where_it_should_full_scale_at_1(self, real, fin, fout, shift, tone):
        ddc = Ddc(fin, fout, real)
        ddc.shift = shift
        n = np.arange(1 << 20)
        x = np.cos(2 * np.pi * tone / fin * n) if real else np.exp(2j * np.pi * tone / fin * n)
        y = run(ddc, x.astype(np.float32 if real else np.complex64))
        assert ddc.out_rate == fout
        amplitude, error = fit(y, fout, tone - shift, settled(ddc))
        assert abs(amplitude - 1) < 1e-4 and error < 1e-5

    @pytest.mark.parametrize("away", [-1.2e6, 1.05e6, 2.5e6])
    def test_outside_the_band_is_100_db_down(self, away):
        ddc = Ddc(64e6, 2e6, True)
        ddc.shift = 7.1e6
        y = run(ddc, np.cos(2 * np.pi * (7.1e6 + away) / 64e6 * np.arange(1 << 20)).astype(np.float32))
        assert np.sqrt(np.mean(np.abs(y[settled(ddc):]) ** 2)) < 1e-5

    def test_the_passband_is_flat_to_80_percent(self):
        ddc = Ddc(10e6, 1e6, False)
        for offset in (-0.4e6, -0.2e6, 0.0, 0.39e6):
            ddc.reset()
            y = run(ddc, np.exp(2j * np.pi * offset / 10e6 * np.arange(1 << 19)).astype(np.complex64))
            assert abs(fit(y, 1e6, offset, settled(ddc))[0] - 1) < 1e-3

    def test_the_output_does_not_depend_on_how_the_input_is_cut(self):
        x = np.random.default_rng(1).standard_normal(300_000).astype(np.float32)
        out = []
        for chunk in (1, 997, 65536):
            ddc = Ddc(64e6, 2e6, True)
            ddc.shift = 5e6
            out.append(run(ddc, x, chunk))
        assert np.array_equal(out[0], out[1]) and np.array_equal(out[1], out[2])

    def test_rates_are_made_exactly(self):
        assert Ddc(64e6, 2.048e6, True).out_rate == 2.048e6
        assert Ddc(64e6, 33e6, True).out_rate == 32e6            # (a real input's band: half its rate)
        for fin, fout in ((10e6, 1e6 * np.pi), (20e6, 44.1e3)):  # not p/q with p and q smooth: resampled
            assert Ddc(fin, fout, False).out_rate == fout

    @pytest.mark.parametrize("real, fin, fout, shift, tone", [
        (False, 20e6, 44.1e3, 1e6, 1.01e6),        # FFTs to a rate they make, then the resampler
        (False, 10e6, 7.3e6, 0.0, 2.5e6),          # the resampler alone (no FFT: complex, 73% of its rate)
        (True, 64e6, 1e6 * np.pi, 7e6, 7.4e6),
    ])
    def test_a_resampled_tone_comes_out_where_it_should(self, real, fin, fout, shift, tone):
        ddc = Ddc(fin, fout, real)
        ddc.shift = shift
        n = np.arange(1 << 20)
        x = np.cos(2 * np.pi * tone / fin * n) if real else np.exp(2j * np.pi * tone / fin * n)
        y = run(ddc, x.astype(np.float32 if real else np.complex64))
        amplitude, error = fit(y, fout, tone - shift, settled(ddc) + 200)
        assert abs(amplitude - 1) < 1e-4 and error < 3e-5

    def test_a_skip_counts_what_the_lost_input_would_have_made(self):
        ddc = Ddc(10e6, 1e6, False)
        made = len(run(ddc, np.zeros(123_456, np.complex64)))
        lost = ddc.skip(1_000_000)
        made += len(run(ddc, np.zeros(500_000, np.complex64)))
        # output keeps time with input: what was made and lost is the input's tenth, less what is pending
        assert made + lost == (123_456 + 1_000_000 + 500_000) // 10 - round(ddc.pending / 10)


@pytest.fixture
def null():
    dev = _samples.NullDevice()
    dev.set_format("float", 32, 32, False)
    return dev


class TestReceiveQueue:
    """The DDC between a device's stream and its queue (hardware_rx.hpp), on the hardware-less device"""

    def test_the_queue_holds_what_the_ddc_makes(self, null):
        assert null.set_rx_ddc(10e6, 1e6) == 1e6
        null.set_rx_buffer(1 << 20)
        null.set_rx_shift(2e6)
        x = np.exp(2j * np.pi * 2.1e6 / 10e6 * np.arange(1 << 20)).astype(np.complex64)
        for i in range(0, len(x), 65536):
            null.dispatch_rx(x[i:i + 65536].tobytes())
        y = null.read_rx()
        assert 0.9 * len(x) / 10 < len(y) <= len(x) / 10
        amplitude, error = fit(y, 1e6, 100e3, 2000)
        assert abs(amplitude - 1) < 1e-4 and error < 1e-5

    def test_a_gap_is_counted_at_the_rate_out(self, null):
        null.set_rx_ddc(10e6, 1e6)
        null.set_rx_buffer(1 << 20)
        null.dispatch_rx(np.zeros(100_000, np.complex64).tobytes())
        made = null.rx_stats()["total"]
        null.skip_rx(1_000_000)
        # what the lost input would have made, and what the input still pending would have: the output keeps time
        assert null.rx_stats()["skipped"] == (100_000 + 1_000_000) // 10 - made

    def test_none_once_it_is_off(self, null):
        null.set_rx_ddc(10e6, 1e6)
        null.set_rx_buffer(1 << 20)
        null.set_rx_ddc(10e6, 0.0)
        null.set_rx_buffer(1 << 20)
        null.dispatch_rx(np.ones(1000, np.complex64).tobytes())
        assert np.array_equal(null.read_rx(), np.ones(1000, np.complex64))


class NarrowSim(Sim):
    """The simulator as a radio that makes 1-10 MS/s"""
    CAPS = dataclasses.replace(Sim.CAPS, rates=[Range(1e6, 10e6)], default_rate=2e6)


class TestDevice:
    def test_a_rate_below_the_hardwares(self):
        sdr = NarrowSim(realtime=False, block_samples=65536, tones=[(30e3, -6)])
        sdr.open()
        try:
            assert min(r.lo for r in sdr.caps.rx_rates) < 1e6   # (and the transmit rates are the hardware's)
            sdr.initialize(freq=100e6, rate=250e3)
            assert sdr.get_rx_sample_rate() == 250e3
            sdr.pump(12)   # (the hardware at 1 MS/s: 0.79 s, of which the queue keeps the last 0.5 s)
            y = sdr.get_samples()
        finally:
            sdr.close()
        assert len(y) == int(NarrowSim.BUFFER_SECONDS * 250e3)
        y = y[len(y) // 2:]
        freq = np.fft.fftfreq(len(y), 1 / 250e3)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]
        assert abs(freq - 30e3) < 2 * 250e3 / len(y)
        assert np.sqrt(np.mean(np.abs(y) ** 2)) == pytest.approx(10 ** (-6 / 20), rel=0.02)

    def test_the_log_says_where_the_ddc_goes_from_and_to(self, caplog):
        sdr = NarrowSim(realtime=False, block_samples=65536)
        sdr.open()
        try:
            with caplog.at_level("INFO"):
                sdr.initialize(freq=100e6, rate=250e3)
                sdr.set_rx_freq(101e6)   # (a retune says nothing more)
                sdr.start_rx()
                sdr.set_rx_sample_rate(2e6)   # (the hardware's own: no DDC)
        finally:
            sdr.close()
        said = [r.getMessage() for r in caplog.records if "software DDC" in r.getMessage()]
        assert len(said) == 1 and "250" in said[0] and "kHz" in said[0] and "MHz" in said[0]

    def test_off_a_rate_the_hardware_cant_make_is_clamped(self):
        sdr = NarrowSim(realtime=False, block_samples=65536)
        sdr.ddc = False
        assert sdr.ddc is False
        sdr.open()
        try:
            assert not sdr.caps.rx_rates   # (empty: the same as `rates`)
            with pytest.warns(UserWarning):
                sdr.initialize(freq=100e6, rate=250e3)
            assert sdr.get_rx_sample_rate() == 1e6
            sdr.ddc = True   # (and on again)
            assert min(r.lo for r in sdr.caps.rx_rates) < 1e6
            sdr.set_rx_sample_rate(250e3)
            assert sdr.get_rx_sample_rate() == 250e3
            sdr.ddc = False  # (a rate in use is clamped)
            assert sdr.get_rx_sample_rate() == 1e6
        finally:
            sdr.close()

    def test_open_takes_ddc(self):
        sdr = NarrowSim(realtime=False, block_samples=65536)
        sdr.open(ddc=False)
        try:
            assert sdr.ddc is False and not sdr.caps.rx_rates
        finally:
            sdr.close()



class SettlingSim(NarrowSim):
    """A gain change takes a while to show, as a HackRF's does: the samples until then are still at the gain before"""
    RETUNE_SAMPLES = 131072

    def _later(self, set_, gain, channel):
        # (inside the settling at every rate used here, 131072 samples being 65 ms at 2 MS/s, and over a block of 8192)
        timer = threading.Timer(0.03, set_, (gain, channel))
        timer.daemon = True
        timer.start()

    def _set_rx_if_gain(self, gain, channel=0):
        self._later(super()._set_rx_if_gain, gain, channel)

    def _set_rx_bb_gain(self, gain, channel=0):
        self._later(super()._set_rx_bb_gain, gain, channel)


class TestFindGainThroughTheDdc:
    """The ADC's overload is the input's: a signal outside the band the DDC keeps clips it all the same"""

    def test_a_strong_signal_outside_the_band_limits_the_gain(self):
        found = {}
        for rate in (250e3, 2e6):   # (2 MS/s: the hardware's own, which sees the signal)
            sdr = NarrowSim(tones=[(30e3, -40), (400e3, -6)], gain_ref=32, block_samples=65536)
            sdr.open()
            try:
                sdr.initialize(freq=100e6, rate=rate)
                sdr.find_gain(count=65536, skip=65536)
                found[rate] = sdr.get_rx_gain_db()
            finally:
                sdr.close()
        assert found[250e3] == found[2e6] < 45   # (not the most gain there is: 102 dB)

    def test_what_a_gain_change_discards_is_not_counted(self):
        """The samples still at the gain before, which a flush skips, aren't the new gain's overload"""
        found = {}
        for rate in (250e3, 2e6):
            sdr = SettlingSim(tones=[(30e3, -40), (400e3, -6)], gain_ref=32, block_samples=8192)
            sdr.open()
            try:
                sdr.initialize(freq=100e6, rate=rate)
                sdr.find_gain(count=65536)
                found[rate] = sdr.get_rx_gain_db()
            finally:
                sdr.close()
        assert abs(found[250e3] - found[2e6]) <= 1   # (a step: not the 13 dB the samples at the gain before cost)

    def test_a_flushed_change_leaves_no_overload_behind(self):
        """`RxMeta.overload` of the block after one: nothing from what was skipped"""
        sdr = SettlingSim(tones=[(30e3, -40), (400e3, 6)], gain_ref=32, block_samples=8192)
        sdr.open()
        try:
            sdr.initialize(freq=100e6, rate=250e3)
            sdr.start_rx()
            assert sdr.read(20000, timeout=5, meta=True)[1].overload > 0.05
            sdr.set_rx_gain(units.dB(0), flush=True)
            assert not sdr.read(20000, timeout=5, meta=True)[1].overload   # (the first block since)
            assert sdr.read(20000, timeout=5, meta=True)[1].overload == 0.0
        finally:
            sdr.close()


class TestOverloadReadOut:
    """`RxMeta.overload`: the converter's samples at full scale, which the DDC's output doesn't show"""

    def _read(self, tones, rate=250e3, gain_ref=32):
        sdr = NarrowSim(tones=tones, gain_ref=gain_ref, block_samples=65536)
        sdr.open()
        try:
            sdr.initialize(freq=100e6, rate=rate)
            sdr.start_rx()
            sdr.read(20000, timeout=5)
            return sdr.read(20000, timeout=5, meta=True)[1]
        finally:
            sdr.close()

    def test_it_is_the_inputs_share_at_full_scale(self):
        assert self._read([(30e3, -40), (400e3, 6)]).overload > 0.05
        assert self._read([(30e3, -40), (400e3, -20)]).overload == 0.0

    def test_none_without_a_ddc(self):
        assert self._read([(30e3, -40)], rate=2e6).overload is None

    def test_it_warns_once(self, caplog):
        with caplog.at_level("WARNING"):
            self._read([(30e3, -40), (400e3, 6)])
        assert len([r for r in caplog.records if "overloaded" in r.getMessage()]) == 1


class TestTrackingThroughTheDdc:
    """Gain tracking sees the converter overload that the DDC's output hides"""

    @pytest.mark.parametrize("channels, mode", [(1, "track"), (1, "track-clip"), (2, "track-clip"), (2, "track")])
    def test_a_signal_that_appears_outside_the_band_lowers_the_gain(self, monkeypatch, channels, mode):
        monkeypatch.setattr(settings.track, "CLIP_HOLD", 0.0)   # (reads here come faster than real time)
        monkeypatch.setattr(settings.track, "DRIFT_DB", 200.0)  # (not by way of the floor)
        sdr = NarrowSim(channels=channels, tones=[(30e3, -40)], gain_ref=32, block_samples=8192, realtime=False)
        sdr.open()
        try:
            sdr.initialize(freq=100e6, rate=250e3)
            target = 0 if channels == 1 else (0, 1)
            for ch in range(channels):
                sdr.set_rx_gain_mode(mode, channel=ch)
            sdr.start_rx(channels=None if channels == 1 else target)
            sdr.read(20000, timeout=5, channel=target)
            before = sdr.get_rx_gain_db()
            for _ in range(2):   # (clean after the search)
                sdr.read(20000, timeout=5, channel=target)
            assert sdr.get_rx_gain_db() == before
            sdr.configure(tones=[(30e3, -40), (400e3, -6)])
            for _ in range(60):
                sdr.read(20000, timeout=5, channel=target)
                if sdr.get_rx_gain_db() < before - 6:
                    break
            assert sdr.get_rx_gain_db() < before - 6
        finally:
            sdr.close()


class TestOffset:
    """`set_rx_offset`: the DDC moves the stream's centre, the radio stays"""

    def _tone_at(self, sdr, n=20000):
        y = sdr.read(n, timeout=5)
        rate = sdr.get_rx_sample_rate()
        return np.fft.fftfreq(len(y), 1 / rate)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]

    @pytest.fixture
    def sdr(self):
        sdr = NarrowSim(tones=[(200e3, -20)], block_samples=65536)   # (200 kHz above the centre of the hardware's stream)
        sdr.open()
        sdr.initialize(freq=100e6, rate=250e3)
        yield sdr
        sdr.close()

    def test_the_stream_moves_and_the_radio_does_not(self, sdr):
        sdr.start_rx()
        sdr.read(20000, timeout=5)
        assert sdr.set_rx_offset(200e3) == 200e3 and sdr.get_rx_offset() == 200e3
        assert sdr.get_rx_freq() == 100.2e6 and sdr._sim_cf == 100e6   # (the radio's own tuning)
        sdr.read(20000, timeout=5)   # (what was in the queue before)
        sdr.read(40000, timeout=5)
        assert abs(self._tone_at(sdr)) < 500

    def test_meta_has_the_event(self, sdr):
        sdr.start_rx()
        sdr.read(1000, timeout=5)
        sdr.set_rx_offset(100e3)
        events = []
        for _ in range(8):
            _, m = sdr.read(20000, timeout=5, meta=True)
            events += [e for e in m.events if e.kind == "freq"]
        assert [e.value for e in events] == [100.1e6]

    @pytest.mark.parametrize("shared", ["channel", "direction", "device"])
    def test_moves_each_channel_once(self, shared):
        class Two(NarrowSim):
            def _capabilities(self, caps):
                caps = super()._capabilities(caps)
                caps.shared["freq"] = shared
                return caps
        with Two(channels=2) as sdr:
            sdr.initialize(freq=100e6, rate=250e3)
            sdr.set_rx_offset(100e3)
            assert [sdr.get_rx_freq(0), sdr.get_rx_freq(1)] == [100.1e6, 100.1e6]
            sdr.set_rx_offset(-50e3)
            assert [sdr.get_rx_freq(0), sdr.get_rx_freq(1)] == [99.95e6, 99.95e6]

    def test_set_freq_keeps_the_offset(self, sdr):
        sdr.set_rx_offset(100e3)
        assert sdr.set_rx_freq(101e6) == 101e6 and sdr.get_rx_offset() == 100e3
        assert sdr._tuning[("freq", "rx", 0)] == 101e6 and sdr._sim_cf == 100.9e6

    def test_beyond_the_band_is_held_to_it(self, sdr):
        low, high = sdr.get_rx_offset_range()
        assert high == pytest.approx(0.4 * 1e6 - 125e3) and low == -high
        with pytest.warns(UserWarning):
            assert sdr.set_rx_offset(500e3) == high

    def test_a_rate_the_hardware_makes_takes_it_off(self, sdr):
        sdr.set_rx_offset(100e3)
        with pytest.warns(UserWarning):
            sdr.set_rx_sample_rate(2e6)
        assert sdr.get_rx_offset() == 0 and sdr.get_rx_freq() == 100.1e6   # (the frequency received stays: the radio retunes)
        assert sdr._sim_cf == 100.1e6

    def test_not_without_a_ddc(self):
        sdr = NarrowSim(realtime=False, block_samples=65536)
        sdr.open(ddc=False)
        try:
            with pytest.raises(Exception, match="DDC"):
                sdr.set_rx_offset(1e3)
        finally:
            sdr.close()


class TestOverAServer:
    zmq = pytest.importorskip("zmq")

    def test_a_client_opens_without_the_ddc_and_turns_it_on_and_off(self):
        import pysdrlib
        from pysdrlib.remote import Server
        with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
            host = server.endpoint.removeprefix("tcp://")
            sdr = pysdrlib.open(f"{host}/sim", ddc=False)
            try:
                assert sdr.get_setting("ddc") is False
                sdr.set_setting("ddc", True)
                assert sdr.get_setting("ddc") is True
                assert "ddc" in sdr.caps.settings
            finally:
                sdr.close()


class TestFilter:
    """The filter's passband and stopband, chosen"""

    def test_a_wider_passband_is_flat_further_out(self):
        for pass_, offset in ((0.4, 0.44e6), (0.45, 0.44e6)):
            ddc = Ddc(10e6, 1e6, False, pass_)
            y = run(ddc, np.exp(2j * np.pi * offset / 10e6 * np.arange(1 << 19)).astype(np.complex64))
            amplitude = fit(y, 1e6, offset, settled(ddc))[0]
            assert (abs(amplitude - 1) < 1e-3) == (pass_ == 0.45)   # (0.44 is in the 0.45's, and on the 0.4's skirt)

    def test_a_shallower_stopband_is_shorter_and_as_deep_as_said(self):
        deep, shallow = Ddc(64e6, 2e6, True, 0.4, 100.0), Ddc(64e6, 2e6, True, 0.4, 60.0)
        assert shallow.delay < deep.delay
        shallow.shift = 7.1e6
        y = run(shallow, np.cos(2 * np.pi * (7.1e6 + 1.2e6) / 64e6 * np.arange(1 << 20)).astype(np.float32))
        level = 20 * np.log10(np.sqrt(np.mean(np.abs(y[settled(shallow):]) ** 2)))
        assert -90 < level < -55

    def test_out_of_range_is_refused(self):
        for args in ((0.2, 100.0), (0.5, 100.0), (0.4, 30.0), (0.4, 150.0)):
            with pytest.raises(ValueError):
                Ddc(10e6, 1e6, False, *args)

    def test_a_device_takes_it_as_properties_and_settings(self):
        sdr = NarrowSim(realtime=False, block_samples=65536, tones=[(30e3, -6)])
        sdr.open()
        try:
            sdr.initialize(freq=100e6, rate=250e3)
            assert (sdr.ddc_bandwidth, sdr.ddc_rejection) == (0.8, 100.0)
            sdr.ddc_bandwidth = 0.9
            sdr.set_setting("ddc_rejection", 70)
            assert (sdr.get_setting("ddc_bandwidth"), sdr.ddc_rejection) == (0.9, 70.0)
            assert sdr.get_rx_sample_rate() == 250e3
            sdr.pump(12)
            assert len(sdr.get_samples()) > 0
            with pytest.raises(Exception, match="ddc_bandwidth"):
                sdr.ddc_bandwidth = 0.99
        finally:
            sdr.close()


class TestTaps:
    """`open_rx_tap`: more channels from the one radio, each at its own centre and rate"""

    def _peak(self, y, rate):
        return np.fft.fftfreq(len(y), 1 / rate)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]

    @pytest.fixture
    def sdr(self):
        sdr = NarrowSim(tones=[(200e3, -20), (-300e3, -26), (20e3, -40)], block_samples=65536)
        sdr.open()
        sdr.initialize(freq=100e6, rate=250e3)
        yield sdr
        sdr.close()

    def test_each_tap_has_its_own_signal(self, sdr):
        with sdr.open_rx_tap(offset=200e3, rate=100e3) as a, sdr.open_rx_tap(offset=-300e3, rate=50e3) as b:
            sdr.start_rx()
            x, y, z = a.read(40000, timeout=5), b.read(20000, timeout=5), sdr.read(20000, timeout=5)
            assert x.dtype == np.complex64 and a.rate == 100e3 and b.rate == 50e3
            assert abs(self._peak(x[2000:], 100e3)) < 100 and abs(self._peak(y[1000:], 50e3)) < 100
            assert abs(self._peak(z, 250e3) - 20e3) < 500
            assert np.sqrt(np.mean(np.abs(x[2000:]) ** 2)) == pytest.approx(10 ** (-20 / 20), rel=0.05)
            assert a.freq == 100.2e6 and b.freq == 99.7e6

    def test_a_tap_moves_with_its_offset_and_ends(self, sdr):
        tap = sdr.open_rx_tap(offset=0.0, rate=100e3)
        sdr.start_rx()
        tap.read(10000, timeout=5)
        tap.offset = 200e3
        tap.flush()
        y = tap.read(40000, timeout=5)
        assert abs(self._peak(y[4000:], 100e3)) < 100
        tap.close()
        with pytest.raises(Exception, match="closed"):
            tap.read(10, timeout=0.1)

    def test_it_does_not_fit_where_the_stream_cant_hold_it(self, sdr):
        with pytest.raises(Exception, match="doesn't fit"):
            sdr.open_rx_tap(offset=450e3, rate=100e3)
        with pytest.raises(Exception, match="at most the radio's"):
            sdr.open_rx_tap(rate=5e6)

    def test_a_tap_that_stopped_fitting_comes_back_with_a_rate_that_fits(self, sdr):
        sdr.set_rx_sample_rate(4e6)   # (the hardware's own: a tap far from the centre fits)
        tap = sdr.open_rx_tap(offset=1.2e6, rate=100e3)
        with pytest.warns(Warning, match="can't follow"):
            sdr.set_rx_sample_rate(1e6)
        assert tap.waiting
        with pytest.raises(Exception, match="doesn't fit"):
            tap.read(10, timeout=0.1)
        sdr.set_rx_sample_rate(4e6)
        assert not tap.waiting
        sdr.start_rx()
        assert len(tap.read(10000, timeout=5)) == 10000
        tap.close()
        assert not tap.waiting

    def test_the_filter_reaches_a_tap_where_the_radio_has_no_ddc_of_its_own(self, sdr):
        sdr.set_rx_sample_rate(4e6)
        tap = sdr.open_rx_tap(offset=0.0, rate=100e3)
        calls = []
        retarget = tap.retarget
        tap.retarget = lambda: (calls.append(1), retarget())
        sdr.ddc_bandwidth = 0.6
        assert calls
        tap.close()

    def test_a_new_rate_makes_it_again(self, sdr):
        tap = sdr.open_rx_tap(offset=200e3, rate=100e3)
        sdr.start_rx()
        tap.read(10000, timeout=5)
        sdr.stop_rx()
        sdr.set_rx_sample_rate(500e3)   # (the DDC from the hardware's 1 MS/s still)
        sdr.start_rx()
        assert len(tap.read(10000, timeout=5)) == 10000
        tap.close()

    def test_no_ddc_no_tap(self):
        sdr = NarrowSim(realtime=False, block_samples=65536)
        sdr.open(ddc=False)
        try:
            with pytest.raises(Exception, match="DDC"):
                sdr.open_rx_tap(rate=100e3)
        finally:
            sdr.close()


class TestNotchAndDigitalGain:
    def _level(self, y, rate, freq, n=None):
        k = np.arange(len(y))
        return abs(np.vdot(np.exp(2j * np.pi * freq / rate * k), y) / len(y))

    @pytest.fixture
    def sdr(self):
        sdr = NarrowSim(tones=[{"freq": 100.1e6, "level": -20}, (20e3, -20)], block_samples=65536)
        sdr.open()
        sdr.initialize(freq=100e6, rate=250e3)
        sdr.start_rx()
        sdr.read(20000, timeout=5)
        yield sdr
        sdr.close()

    def test_a_notch_takes_one_signal_out_and_leaves_the_rest(self, sdr):
        y = sdr.read(40000, timeout=5)
        assert self._level(y, 250e3, 100e3) == pytest.approx(0.1, rel=0.05)
        assert sdr.add_rx_notch(100.1e6, 2e3) == [(100.1e6, 2e3)]
        sdr.read(20000, timeout=5)   # (what was queued)
        y = sdr.read(40000, timeout=5)
        assert self._level(y, 250e3, 100e3) < 0.1 * 10 ** (-40 / 20)
        assert self._level(y, 250e3, 20e3) == pytest.approx(0.1, rel=0.05)
        sdr.remove_rx_notch(100.1e6)
        sdr.read(20000, timeout=5)
        assert self._level(sdr.read(40000, timeout=5), 250e3, 100e3) == pytest.approx(0.1, rel=0.05)

    def test_a_notch_stays_where_it_is_over_the_air_when_the_radio_retunes(self, sdr):
        sdr.add_rx_notch(100.1e6, 2e3)
        sdr.set_rx_freq(100.05e6, flush=True)   # (the signal is at +50 kHz now)
        sdr.read(30000, timeout=5)
        y = sdr.read(40000, timeout=5)
        assert self._level(y, 250e3, 50e3) < 0.1 * 10 ** (-40 / 20)

    def test_digital_gain(self, sdr):
        base = np.sqrt(np.mean(np.abs(sdr.read(40000, timeout=5)) ** 2))
        assert sdr.set_rx_digital_gain(6.0206) == 6.0206 and sdr.get_rx_digital_gain() == 6.0206
        sdr.read(30000, timeout=5)
        louder = np.sqrt(np.mean(np.abs(sdr.read(40000, timeout=5)) ** 2))
        assert louder / base == pytest.approx(2.0, rel=0.02)

    def test_a_level_calibration_is_for_the_digital_gain_it_was_made_at(self, sdr):
        sdr.set_level_calibration(-30.0)
        assert sdr.get_level_calibration()["holds"]
        sdr.set_rx_digital_gain(3.0)
        assert not sdr.get_level_calibration()["holds"]


class TestLoOffset:
    """`set_rx_lo_offset`: the radio tuned away from what is received, and run fast enough for the DDC to bring it back"""

    @pytest.fixture
    def sdr(self):
        sdr = NarrowSim(tones=[(1.5e6, -20)], block_samples=65536)   # (1.5 MHz above wherever the hardware is tuned)
        sdr.open()
        sdr.initialize(freq=100e6, rate=2e6)
        yield sdr
        sdr.close()

    def state(self, sdr):
        """(frequency received, rate received, the hardware's tuning, the hardware's rate)"""
        return sdr.get_rx_freq(), sdr.get_rx_sample_rate(), sdr._sim_cf, sdr._rx_rate

    def test_it_is_a_control(self, sdr):
        from pysdrlib import controls
        found = {c.key: c for c in controls.controls(sdr)}
        assert "lo_offset" in found and found["lo_offset"].when == ("set:ddc", True) and found["lo_offset"].value == 0.0
        assert controls.apply(sdr, "lo_offset", "1.5M") == 1.5e6 and controls.apply(sdr, "lo_offset", "off") == 0.0
        assert {c.key: c for c in controls.controls(sdr)}["lo_offset"].value == 0.0
        assert controls.apply_noted(sdr, "lo_offset", 1.0e6)[1] is None

    def test_the_radio_moves_and_runs_faster_and_the_stream_stays(self, sdr):
        assert sdr.set_rx_lo_offset(1.5e6) == 1.5e6 == sdr.get_rx_lo_offset()
        assert self.state(sdr) == (100e6, 2e6, 98.5e6, 8e6)
        sdr.start_rx()
        y = sdr.read(40000, timeout=5)[20000:]
        freq = np.fft.fftfreq(len(y), 1 / 2e6)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]
        assert abs(freq) < 500   # (what is 1.5 MHz above the LO is the centre of the stream)

    def test_it_can_be_set_while_receiving(self, sdr):
        sdr.start_rx()
        sdr.read(20000, timeout=5)
        sdr.set_rx_lo_offset(1.5e6, flush=True)
        x, m = sdr.read(20000, timeout=5, meta=True)
        assert m.freq == 100e6 and m.rate == 2e6 and len(x) == 20000

    def test_auto_puts_the_lo_just_outside_the_band(self, sdr):
        assert sdr.set_rx_lo_offset("auto") == pytest.approx(0.6 * 2e6) == sdr.get_rx_lo_offset()
        with pytest.raises(err.InvalidValue):
            sdr.set_rx_lo_offset("sideways")

    def test_below_too(self, sdr):
        sdr.set_rx_lo_offset(-1.5e6)
        assert self.state(sdr) == (100e6, 2e6, 101.5e6, 8e6)

    def test_it_holds_across_a_retune_and_a_rate_change(self, sdr):
        sdr.set_rx_lo_offset(1.5e6)
        sdr.set_rx_freq(200e6)
        assert self.state(sdr) == (200e6, 2e6, 198.5e6, 8e6)
        sdr.set_rx_sample_rate(1e6)
        assert self.state(sdr)[:3] == (200e6, 1e6, 198.5e6) and sdr.get_rx_lo_offset() == 1.5e6

    def test_nought_puts_it_back(self, sdr):
        sdr.set_rx_lo_offset(1.5e6)
        assert sdr.set_rx_lo_offset(0) == 0
        assert self.state(sdr) == (100e6, 2e6, 100e6, 2e6) and sdr.get_rx_offset() == 0

    def test_one_with_no_room_changes_nothing(self, sdr):
        with pytest.raises(err.InvalidValue, match="no rate"):
            sdr.set_rx_lo_offset(4e6)
        assert self.state(sdr) == (100e6, 2e6, 100e6, 2e6) and sdr.get_rx_lo_offset() == 0

    def test_a_rate_with_no_room_brings_the_lo_in_until_one_has_it(self, sdr):
        sdr.set_rx_lo_offset(1.5e6)
        with pytest.warns(UserWarning, match="room for the LO"):
            sdr.set_rx_sample_rate(8e6)
        assert sdr.get_rx_freq() == 100e6 and sdr._sim_cf == 100e6 - sdr.get_rx_lo_offset()
        sdr.set_rx_sample_rate(2e6)
        assert self.state(sdr) == (100e6, 2e6, 98.5e6, 8e6)

    def test_set_rx_offset_replaces_it(self, sdr):
        sdr.set_rx_lo_offset(1.5e6)
        sdr.set_rx_offset(1e6)
        assert sdr.get_rx_lo_offset() == 0 and sdr.get_rx_offset() == 1e6 and sdr.get_rx_freq() == 99.5e6

    def test_turning_the_ddc_off_puts_the_lo_back(self, sdr):
        sdr.set_rx_lo_offset(1.5e6)
        sdr.ddc = False
        assert self.state(sdr) == (100e6, 2e6, 100e6, 2e6)
        with pytest.raises(err.NotSupported):
            sdr.set_rx_lo_offset(1.5e6)


def test_strict_offset_error_does_not_claim_a_clamp():
    sdr = NarrowSim(block_samples=65536)
    sdr.open()
    try:
        sdr.initialize(freq=100e6, rate=100e3)
        sdr.strict = True
        with pytest.raises(Exception) as e:
            sdr.set_rx_offset(5e6)
        assert "using" not in str(e.value)
    finally:
        sdr.close()


class TestBadValues:
    @pytest.fixture
    def sdr(self):
        sdr = NarrowSim(block_samples=65536)
        sdr.open()
        sdr.initialize(freq=100e6, rate=250e3)
        yield sdr
        sdr.close()

    def test_nothing_not_finite_is_taken(self, sdr):
        nan, inf = float("nan"), float("inf")
        with pytest.raises(err.InvalidValue):
            sdr.set_rx_offset(nan)
        assert sdr.get_rx_offset() == 0 and sdr.get_rx_freq() == 100e6
        for freq, width in ((100e6, inf), (100e6, nan), (nan, 1e3)):
            with pytest.raises(err.InvalidValue):
                sdr.add_rx_notch(freq, width)
        with pytest.raises(err.InvalidValue):
            sdr.open_rx_tap(offset=nan, rate=100e3)
        with pytest.raises(err.InvalidValue):
            sdr.open_rx_tap(rate=nan)
        with sdr.open_rx_tap(offset=0.0, rate=100e3) as tap:
            with pytest.raises(err.InvalidValue):
                tap.offset = nan
            with pytest.raises(err.InvalidValue):
                tap.read(-1)

    def test_taps_do_not_outlive_the_radio(self, sdr):
        tap = sdr.open_rx_tap(offset=0.0, rate=100e3)
        sdr.close()
        sdr.open()
        sdr.initialize(freq=100e6, rate=250e3)   # (a tap left behind would warn that it can't follow)
        assert not sdr._taps
        with pytest.raises(err.InvalidValue, match="closed"):
            tap.read(10, timeout=0.1)


class TestTune:
    """`tune_rx`: the DDC where it reaches, a retune where it doesn't"""

    @pytest.fixture
    def sdr(self):
        sdr = NarrowSim(tones=[(200e3, -20)], block_samples=65536)
        sdr.open()
        sdr.initialize(freq=100e6, rate=250e3)
        yield sdr
        sdr.close()

    def test_a_near_frequency_is_a_pan_and_a_far_one_a_retune(self, sdr):
        assert sdr.tune_rx(100.2e6) == 100.2e6 and sdr._sim_cf == 100e6 and sdr.get_rx_offset() == 200e3   # (the radio did not move)
        assert sdr.tune_rx(100.1e6) == 100.1e6 and sdr._sim_cf == 100e6 and sdr.get_rx_offset() == 100e3
        far = sdr.tune_rx(150e6)   # (a retune keeps the offset: the radio goes to what puts the centre at 150 MHz)
        assert far == 150e6 and sdr._sim_cf == 150e6 - sdr.get_rx_offset() and sdr._sim_cf != 100e6

    def test_not_while_the_lo_is_kept_off_the_center(self, sdr):
        sdr.set_rx_lo_offset(100e3)
        sdr.tune_rx(100.05e6)   # (a pan would undo the offset: the radio is retuned, 100 kHz under the center)
        assert sdr.get_rx_freq() == 100.05e6 and sdr.get_rx_lo_offset() == 100e3 and sdr._sim_cf == 100.05e6 - 100e3

    def test_a_radio_with_no_ddc_retunes(self):
        from pysdrlib.sim.sim import Sim
        with Sim(realtime=False) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            assert sdr.tune_rx(101e6) == 101e6 and sdr.get_rx_freq() == 101e6

    def test_an_automatic_antenna_is_picked_again_after_a_pan(self, sdr, monkeypatch):
        picked = []
        monkeypatch.setattr(type(sdr), "is_rx_antenna_auto", lambda self, channel=0: True)
        monkeypatch.setattr(type(sdr), "_ports_to_pick", lambda self, d, channel: ["A", "B"])
        monkeypatch.setattr(type(sdr), "_auto_port", lambda self, d, channel, freq, were=None: picked.append(freq))
        sdr.tune_rx(100.1e6)
        assert picked == [100.1e6] and sdr.get_rx_offset() == 100e3
