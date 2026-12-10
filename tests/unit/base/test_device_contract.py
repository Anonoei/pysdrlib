"""What every hardware device must do, run against each one in tests/support/devices.py over a fake driver.

No hardware or driver library is needed. Device-specific behavior (gain stages, rates) is tested in
test_<device>_api.py.
"""
import math
import warnings

import numpy as np
import pytest

from pysdrlib import err
from pysdrlib.base import convert
from pysdrlib.base.native import NativeDevice

from support.devices import SAMPLES
from pysdrlib.base.caps import Port


def test_is_a_native_device(spec):
    cls = spec.device_class
    assert issubclass(cls, NativeDevice)
    assert isinstance(cls.SAMPLE_FORMAT, convert.SampleFormat)
    assert cls.NAME and cls.CAPS is not None


class TestOpenClose:
    def test_open(self, sdr):
        assert sdr.state["open"]

    def test_not_found_maps_to_nodevice(self, make_sdr, spec):
        sdr = make_sdr(open_error=spec.lib.err.NOT_FOUND())
        with pytest.raises(err.NoDevice):
            sdr.open()
        assert not sdr.state["open"]

    def test_local_devices_answer_what_remote_ones_add(self, sdr):
        assert sdr.is_controller and sdr.id is None and sdr.granted is None

    def test_the_radio_is_where_it_says_straight_after_open(self, sdr, spec):
        """A radio's own power-on rate and frequency are not the ones reported: a stream started without tuning must get
        what get_rx_* says"""
        assert spec.rates(sdr) and spec.rates(sdr)[-1] == sdr.get_rx_sample_rate()
        assert spec.freqs(sdr) and spec.freqs(sdr)[-1] == sdr.get_rx_freq()

    def test_reopening_puts_the_radio_back_where_it_says(self, sdr, spec):
        sdr.set_rx_sample_rate(spec.rate)
        freq = sdr.set_rx_freq(spec.caps.default_freq + 1_000_000)
        sdr.close()
        sdr.open()
        assert spec.rates(sdr)[-1] == sdr.get_rx_sample_rate() and spec.freqs(sdr)[-1] == sdr.get_rx_freq() == freq

    def test_close(self, sdr):
        sdr.close()
        assert not sdr.state["open"] and sdr.device.names()[-1] == "close"

    def test_context_manager(self, make_sdr):
        with make_sdr() as sdr:
            assert sdr.state["open"]
        assert not sdr.state["open"]

    def test_everything_requires_open(self, make_sdr):
        sdr = make_sdr()
        for call in (sdr.set_rx_freq, sdr.set_rx_sample_rate, sdr.set_rx_gain, sdr.start_rx, sdr.get_samples):
            with pytest.raises(err.NotOpen):
                call()


class TestTuning:
    def test_set_freq_reaches_the_driver_as_int(self, sdr, spec):
        freq = spec.caps.default_freq
        assert sdr.set_rx_freq(freq) == freq
        assert set(spec.freqs(sdr)) == {freq}
        if spec.freq_call == "set_freq":   # libhackrf, librtlsdr... take whole hertz
            assert isinstance(spec.freqs(sdr)[0], int)

    def test_a_frequency_out_of_range_is_refused_and_nothing_moves(self, sdr, spec):
        sdr.set_rx_freq(spec.caps.default_freq)
        asked = len(spec.freqs(sdr))
        for freq in (spec.caps.freq[-1].hi * 2, spec.caps.freq[0].lo // 2):
            with pytest.raises(err.InvalidValue):
                sdr.set_rx_freq(freq)
            with pytest.raises(err.InvalidValue):
                sdr.initialize(freq=freq)
        assert len(spec.freqs(sdr)) == asked and sdr.get_rx_freq() == spec.caps.default_freq

    def test_a_transmit_value_out_of_range_is_refused(self, sdr, spec):
        if not sdr.caps.channels.get("tx"):
            pytest.skip("receive only")
        with pytest.raises(err.InvalidValue):
            sdr.set_tx_freq(spec.caps.freq[0].lo // 2)
        for rate in (spec.caps.rates[0].lo // 2, spec.caps.rates[-1].hi * 2):
            with pytest.raises(err.InvalidValue):
                sdr.set_tx_sample_rate(rate)

    def test_a_chain_moves_the_radio_to_its_if_and_is_in_the_context(self, sdr, spec):
        """set_chains: frequencies are over the air, the radio tunes the IF; get_rx_context says the chain and the rest"""
        from pysdrlib.base import caps
        f_if = spec.caps.default_freq
        chain = caps.Chain(lo=f_if + 5e9, invert=True, name="test LNB")
        sdr.set_chains([chain])
        try:
            rf = chain.to_rf(f_if)
            assert sdr.set_rx_freq(rf) == rf and spec.freqs(sdr)[-1] == int(f_if)
            c = sdr.get_rx_context()
            assert c.freq == rf and c.chain == chain and c.inverted and c.rate == sdr.get_rx_sample_rate()
        finally:
            sdr.set_chains(None)
        assert not sdr.get_rx_context().inverted

    def test_the_context_has_the_whole_correction_and_how_well_it_is_known(self, sdr, spec):
        """set_freq_correction(accuracy=) on every driver (one that overrides it too); get_rx_context's ppm is the whole
        correction, however the driver splits it between the hardware and the tuning"""
        sdr.set_freq_correction(3.25, accuracy=0.5)
        c = sdr.get_rx_context()
        assert c.ppm == sdr.get_freq_correction() == 3.25 and c.ppm_accuracy == sdr.get_freq_correction_accuracy() == 0.5
        sdr.set_freq_correction(0)
        assert sdr.get_freq_correction_accuracy() is None   # a new correction: how well it is known, not said
        with pytest.raises(ValueError):
            sdr.set_freq_correction(1, accuracy=-1)

    def test_a_level_calibration_holds_while_the_gains_and_frequency_do(self, sdr, spec):
        """set_level_calibration: get_rx_context carries it at the gains and frequency it was made at, None off them"""
        f = sdr.set_rx_freq(spec.caps.default_freq)
        sdr.set_rx_gain(0.5)
        cal = sdr.set_level_calibration(-60.0, accuracy=0.5, span=4e6)
        assert cal["holds"] and cal["freq"] == f and cal["span"] == 4e6 and cal == sdr.get_level_calibration()
        c = sdr.get_rx_context()
        assert c.level_offset == -60.0 and c.level_accuracy == 0.5
        if [r for r in spec.caps.freq if r.lo <= f + 10e6 <= r.hi]:
            sdr.set_rx_freq(f + 10e6)    # off the span
            assert sdr.get_rx_context().level_offset is None and not sdr.get_level_calibration()["holds"]
            sdr.set_rx_freq(f)
        assert sdr.get_rx_context().level_offset == -60.0
        if sdr.get_rx_gain() != 0.0:
            sdr.set_rx_gain(0.0)         # another gain
            assert sdr.get_rx_context().level_offset is None and sdr.get_rx_context().level_accuracy is None
        sdr.set_level_calibration(None)
        assert sdr.get_level_calibration() is None and sdr.get_rx_context().level_offset is None
        with pytest.raises(ValueError):
            sdr.set_level_calibration(-60, accuracy=-1)

    def test_a_chain_given_after_tuning_says_where_the_radio_is_over_the_air(self, sdr, spec):
        """set_chains doesn't move the radio: get_rx_freq becomes what its IF is through the new chain, and back"""
        from pysdrlib.base import caps
        f_if = sdr.set_rx_freq(spec.caps.default_freq)
        chain = caps.Chain(lo=f_if + 5e9, invert=True)
        sdr.set_chains([chain])
        try:
            assert sdr.get_rx_freq() == chain.to_rf(f_if) and spec.freqs(sdr)[-1] == int(f_if)
        finally:
            sdr.set_chains(None)
        assert sdr.get_rx_freq() == f_if

    def test_defaults_when_none(self, sdr, spec):
        sdr.set_rx_freq()
        sdr.set_rx_sample_rate()
        assert spec.freqs(sdr)[-1] == int(spec.caps.default_freq)
        assert sdr.get_rx_freq() == spec.caps.default_freq and sdr.get_rx_sample_rate() == spec.caps.default_rate

    def test_sample_rate_reaches_the_driver(self, sdr, spec):
        assert sdr.set_rx_sample_rate(spec.rate) == spec.rate
        assert sdr.get_rx_sample_rate() == spec.rate
        assert spec.rates(sdr)[-1] == spec.rate

    def test_sample_rate_is_clamped_with_a_warning(self, sdr, spec):
        lowest = min(r.lo for r in sdr.caps.rx_rates or spec.caps.rates)   # (the DDC's, where the device has one)
        with pytest.warns(Warning):
            sdr.set_rx_sample_rate(lowest / 2)
        assert sdr.get_rx_sample_rate() == pytest.approx(lowest, rel=1e-12)
        with pytest.warns(Warning):
            sdr.set_rx_sample_rate(spec.caps.rates[-1].hi * 2)
        assert sdr.get_rx_sample_rate() == spec.caps.rates[-1].hi

    def test_sample_rate_resizes_the_buffer(self, sdr, spec):
        sdr.set_rx_sample_rate(spec.rate)
        assert sdr.device.of("set_rx_buffer")[-1] == (int(type(sdr).BUFFER_SECONDS * spec.rate),)

    def test_a_rate_below_the_hardwares_is_made_by_the_ddc(self, sdr, spec):
        """The hardware runs at the first whole multiple of it that it makes, the DDC decimates, and everything else is
        the rate's: what is reported, the queue's size, a transmitter on the same clock aside"""
        if not getattr(type(sdr), "DDC", False):
            pytest.skip("no DDC")
        lowest = min(r.lo for r in spec.caps.rates)
        rate = lowest / 4.5
        sdr.start_rx()
        with warnings.catch_warnings():
            warnings.simplefilter("error")   # (made, not clamped)
            assert sdr.set_rx_sample_rate(rate) == pytest.approx(rate, rel=1e-12)
        assert sdr.get_rx_sample_rate() == pytest.approx(rate, rel=1e-12)
        source = sdr.device.of("set_rx_ddc")[-1][0]
        assert source >= lowest and (source / rate) == round(source / rate)
        # (BUFFER_SECONDS of it, or two of the vendor library's deliveries where those are longer: the RTL-SDR's)
        deliveries = math.ceil(2 * type(sdr).TRANSFER_SAMPLES * rate / source)
        assert sdr.device.of("set_rx_buffer")[-1][0] == max(int(type(sdr).BUFFER_SECONDS * rate), deliveries)
        if sdr.caps.channels.get("tx") and sdr.caps.shared.get("rate") == "device":
            assert sdr.get_tx_sample_rate() == pytest.approx(source, rel=1e-9)
        sdr.set_rx_sample_rate(spec.rate)   # one the hardware makes: no DDC
        assert sdr.get_rx_sample_rate() == spec.rate
        assert sdr.device.of("set_rx_buffer")[-1][0] == int(type(sdr).BUFFER_SECONDS * spec.rate)


class TestCaps:
    def test_defaults_are_within_limits(self, spec):
        c = spec.caps
        assert any(c.default_freq in r for r in c.freq) and any(c.default_rate in r for r in c.rates)
        assert any(spec.rate in r for r in c.rates)

    def test_rx_stages_are_declared(self, spec):
        assert spec.caps.gains["rx"], "a receiver has at least one gain stage"

    def test_every_stage_has_a_setter_taking_its_default(self, sdr, spec):
        for direction in ("RX", "TX"):
            for name, stage in spec.caps.gains[direction.lower()].items():
                setter = getattr(sdr, f"set_{direction.lower()}_{name.lower()}_gain")
                default = 0 if stage.default is None else stage.default
                assert setter() == stage.default or stage.default is None
                assert setter(default) == default

    def test_total_gain_covers_the_declared_stages(self, sdr, spec):
        sdr.set_rx_gain()
        total = sdr.get_rx_gain_db()
        assert set(sdr.get_rx_gains_db()) == set(spec.caps.gains["rx"]) and total == sum(sdr.get_rx_gains_db().values())

    def test_transmit_matches_the_declaration(self, sdr, spec):
        assert bool(spec.caps.gains["tx"]) == type(sdr).CAN_TRANSMIT
        if not type(sdr).CAN_TRANSMIT:
            return
        sdr.set_tx_gain()
        assert set(sdr.get_tx_gains_db()) == set(spec.caps.gains["tx"])


class TestFindGain:
    def test_snr_goal_searches_the_drivers_own_gains(self, sdr, spec, monkeypatch):
        """find_gain(goal="snr") over each driver's gain stages, its reads standing in for a radio whose front-end
        noise grows with the gain over a fixed ADC floor"""
        stages = sdr.rx_gain_stages()
        if not stages:
            pytest.skip("no receive gain")
        top = sum(s.max for s in stages.values())
        rng = np.random.default_rng(0)

        def read(count, timeout=None, meta=False, channel=0, **kwargs):
            front = 10 ** ((sdr.get_rx_gain_db() - top - 20) / 20)   # -20 dBFS at the most gain
            sigma = np.sqrt((front ** 2 + 1e-6) / 2)
            return (sigma * (rng.standard_normal(count) + 1j * rng.standard_normal(count))).astype(np.complex64)

        monkeypatch.setattr(sdr, "read", read)
        sdr.set_rx_sample_rate(spec.rate)
        r = sdr.find_gain(goal="snr", report=True, count=4096)
        assert r.gain == sdr.get_rx_gain() and r.gain_db <= r.clip_db and len(r.floor_db) >= 2
        assert sdr.set_rx_gain("auto-snr") == sdr.get_rx_gain()


class TestRx:
    def test_start_queues_in_the_driver_before_streaming(self, sdr):
        """Samples are converted and queued by the extension's own thread""" 
        sdr.start_rx()
        names = sdr.device.names()
        assert sdr.state["rx"] and names.index("set_rx_buffer") < names.index("reset_rx_stats") < names.index("start_rx")
        sdr.stop_rx()
        assert not sdr.state["rx"] and "stop_rx" in sdr.device.names()

    def test_start_sizes_the_buffer_for_the_rate(self, sdr, spec):
        sdr.set_rx_sample_rate(spec.rate)
        sdr.start_rx()
        assert sdr.device.of("set_rx_buffer")[-1] == (int(type(sdr).BUFFER_SECONDS * spec.rate),)

    def test_samples_arrive_as_complex64(self, sdr, spec):
        sdr.set_rx_sample_rate(spec.rate)
        sdr.start_rx()
        _, raw = spec.raw()
        sdr.device.deliver(raw)
        samples = sdr.get_samples()
        assert samples.dtype == np.complex64   # every device returns complex64, no complex128 intermediate
        np.testing.assert_allclose(samples, SAMPLES, rtol=0, atol=spec.atol or 1e-7)

    def test_only_the_valid_bytes_are_used(self, sdr, spec):
        sdr.set_rx_sample_rate(spec.rate)
        sdr.start_rx()
        raw = np.concatenate([spec.raw()[1], spec.raw()[1]])
        sdr.device.deliver(raw, raw.nbytes // 2)
        np.testing.assert_allclose(sdr.get_samples(), SAMPLES, rtol=0, atol=spec.atol or 1e-7)

    def test_samples_are_consumed_by_reading(self, sdr, spec):
        sdr.set_rx_sample_rate(spec.rate)
        sdr.start_rx()
        sdr.device.deliver(spec.raw()[1])
        assert len(sdr.get_samples()) == len(SAMPLES)
        assert len(sdr.get_samples()) == 0

    def test_instances_do_not_share_a_queue(self, make_sdr, spec):
        a, b = make_sdr(), make_sdr()
        a.open(); b.open()
        a.set_rx_sample_rate(spec.rate); a.start_rx()
        a.device.deliver(spec.raw()[1])
        assert len(b.device.read_rx()) == 0 and len(a.get_samples()) == len(SAMPLES)


class FakeClock:
    def __init__(self):
        self.now = 1000.0
    def __call__(self):
        return self.now


@pytest.fixture
def rx(sdr, spec):
    """A receiving device whose watchdog runs on a fake clock: rx.clock.now += 2 is two seconds passing.
    rx.deliver(n) is the driver delivering n samples."""
    sdr.clock = FakeClock()
    sdr._watchdog._clock = sdr.clock
    sdr.device.clock = sdr.clock   # the fake driver's transfers are timed on it too
    sdr.set_rx_sample_rate(spec.rate)
    sdr.start_rx()
    def deliver(n):
        raw = np.tile(spec.raw()[1], -(-n // len(SAMPLES)))[: n * 2]
        sdr.device.deliver(raw)
    sdr.deliver = deliver
    return sdr


class TestWatchdog:
    """Stalls and dropped samples are reported, not silently turned into empty reads"""

    def test_a_stalled_device_raises(self, rx):
        rx.deliver(100)
        rx.clock.now += 2
        assert len(rx.get_samples()) == 100   # what had arrived is returned first
        with pytest.raises(err.StreamStalled, match=type(rx).NAME):
            rx.get_samples()
        assert rx.stats.stalls == 1

    def test_keeps_raising_until_data_resumes(self, rx):
        rx.clock.now += 2
        for _ in range(3):
            with pytest.raises(err.StreamStalled):
                rx.get_samples()
        assert rx.stats.stalls == 1   # one stall, however often it is observed
        rx.deliver(100)
        assert len(rx.get_samples()) == 100

    def test_a_device_that_never_starts_stalls(self, rx):
        rx.clock.now += 2
        with pytest.raises(err.StreamStalled):
            rx.get_samples()

    def test_a_flowing_stream_does_not_raise(self, rx):
        for _ in range(10):
            rx.clock.now += 0.5
            rx.deliver(int(0.5 * rx.get_rx_sample_rate()))
            assert len(rx.get_samples()) == int(0.5 * rx.get_rx_sample_rate())

    def test_timeout_is_configurable_and_can_be_disabled(self, rx):
        assert rx.stall_timeout == type(rx).STALL_TIMEOUT
        rx.stall_timeout = 5
        rx.clock.now += 2
        assert len(rx.get_samples()) == 0
        rx.stall_timeout = None
        rx.clock.now += 1000
        assert len(rx.get_samples()) == 0

    def test_not_watched_when_not_receiving(self, rx):
        rx.stop_rx()
        rx.clock.now += 1000
        assert len(rx.get_samples()) == 0 and rx.stats.age is None

    def test_start_rx_starts_counting_afresh(self, rx):
        rx.clock.now += 2
        with pytest.raises(err.StreamStalled):
            rx.get_samples()
        rx.stop_rx()
        rx.start_rx()
        assert rx.stats.samples == rx.stats.stalls == rx.stats.missing == rx.stats.dropped == 0
        rx.get_samples()

    def test_samples_not_read_in_time_are_reported_once(self, rx):
        rx.device.set_rx_buffer(8)
        rx.deliver(100)   # far more than the buffer holds
        with pytest.warns(Warning, match="dropped") as caught:
            rx.get_samples()
        assert len(caught) == 1 and rx.stats.dropped == 92
        rx.deliver(4)
        with warnings_as_errors():
            rx.get_samples()   # nothing new was lost

    def test_samples_the_device_failed_to_deliver_are_reported(self, rx):
        rx.deliver(1000)
        rx.clock.now += 0.5   # half a second at the sample rate, and only 1000 samples arrived
        with pytest.warns(Warning, match="fewer samples"):
            rx.get_samples()
        assert rx.stats.missing > 0.5 * rx.get_rx_sample_rate() * 0.5 * 0.8 and rx.stats.stalls == 0

    def test_a_continuing_shortfall_warns_once(self, rx):
        rx.deliver(1000)
        with pytest.warns(Warning, match="fewer samples") as caught:
            for _ in range(4):
                rx.clock.now += 0.25   # four short windows, still inside the stall timeout
                rx.get_samples()
        assert len(caught) == 1 and rx.stats.missing > 0

    def test_a_healthy_stream_warns_about_nothing(self, rx):
        with warnings_as_errors():
            for _ in range(20):
                rx.clock.now += 0.25
                rx.deliver(int(0.25 * rx.get_rx_sample_rate()))
                rx.get_samples()
        assert rx.stats.missing == rx.stats.dropped == rx.stats.stalls == 0

    def test_stats(self, rx):
        rx.deliver(1000)
        rx.clock.now += 0.1
        assert rx.stats.samples == 1000 and rx.stats.age == pytest.approx(0.1)


class warnings_as_errors:
    def __enter__(self):
        import warnings
        self._ctx = warnings.catch_warnings()
        self._ctx.__enter__()
        warnings.simplefilter("error")
    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)


@pytest.mark.hardware
def test_hardware_watchdog_never_hides_a_stall(spec, hardware):
    """However the real device behaves, a stream either keeps up with its rate or says it stalled"""
    import time
    stalled, received = False, 0
    with spec.device_class() as sdr:
        sdr.initialize(spec.caps.default_freq, spec.rate)
        start = time.perf_counter()
        sdr.start_rx()
        while time.perf_counter() - start < 3 and not stalled:
            time.sleep(0.05)
            try:
                received += len(sdr.get_samples())
            except err.StreamStalled:
                stalled = True
        elapsed = time.perf_counter() - start
        stats = sdr.stats
        sdr.stop_rx()
    if stalled:
        assert stats.stalls >= 1 and stats.age > sdr.stall_timeout
    else:
        assert received > 0.8 * spec.rate * (elapsed - 0.5), f"{received:,} samples in {elapsed:.1f}s without a stall report"


def test_double_start_and_stop_only_warn(sdr):
    sdr.start_rx()
    sdr.start_rx()
    sdr.stop_rx()
    sdr.stop_rx()
    assert sdr.device.names().count("start_rx") == 1


@pytest.mark.hardware
def test_hardware_streams_straight_after_open(spec, hardware):
    """Opened and started with no tuning, the device streams at the rate it reports (as a remote client that only
    calls start_rx does). The RX888 streamed nothing like this: its ADC idles until it is first tuned"""
    import time
    with spec.device_class() as sdr:
        sdr.start_rx()
        time.sleep(1.0)
        received = sdr.device.rx_stats()["total"]
        sdr.stop_rx()
    assert received > 0.5 * sdr.get_rx_sample_rate(), f"{received:,} samples in 1 s at {sdr.get_rx_sample_rate():,.0f} S/s"


@pytest.mark.hardware
def test_hardware_rx_roundtrip(spec, hardware):
    """The real device through the whole Python stack: tune, stream, read complex64"""
    import time
    with spec.device_class() as sdr:
        sdr.initialize(spec.caps.default_freq, spec.rate)
        sdr.start_rx()
        time.sleep(0.4)
        samples = sdr.get_samples()
        sdr.stop_rx()
    assert samples.dtype == np.complex64 and len(samples) > 0
    assert np.isfinite(samples).all()
    assert max(np.abs(samples.real).max(), np.abs(samples.imag).max()) <= 1.0   # I and Q each, not the magnitude


def test_a_named_port_picks_what_to_receive(sdr):
    antennas = sdr.rx_antennas()
    sdr.set_ports({"IN": Port(0, rx=antennas[-1] if antennas else True)})
    sdr.start_rx(ports="IN")
    assert sdr.rx_channels == (0,) and sdr.rx_ports == ("IN",)
    assert sdr.get_rx_antenna() == (antennas[-1] if antennas else None)
    sdr.stop_rx()


def test_ports_that_cant_be_used_are_refused(sdr):
    with pytest.raises(err.InvalidValue):
        sdr.set_ports({"X": Port(7, rx=True)})
    with pytest.raises(err.InvalidValue):
        sdr.set_ports({"X": Port(0, rx="no such antenna")})
    sdr.set_ports({"A": Port(0, rx=(sdr.rx_antennas() or [True])[0])})
    for kwargs in ({"ports": "B"}, {"ports": ("A", "A")}, {"ports": "A", "channels": 0}):
        with pytest.raises(err.InvalidValue):
            sdr.start_rx(**kwargs)
    assert not sdr.state["rx"]


def test_a_radio_without_a_bias_tee_says_not_supported(sdr):
    if "bias_t" in sdr.settings():
        pytest.skip("has a bias tee")
    with pytest.raises(err.NotSupported):
        sdr.set_bias_t(True)


def test_the_simulator_has_no_bias_tee_either():
    import pysdrlib
    with pysdrlib.open("sim") as sim, pytest.raises(err.NotSupported, match="no bias tee"):
        sim.set_bias_t(True)
