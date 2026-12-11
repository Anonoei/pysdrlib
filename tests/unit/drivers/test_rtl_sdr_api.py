"""RTL-SDR's own Python behaviour over a fake driver. What every device does is in test_device_contract.py."""
import pytest

from support.devices import BY_NAME, FakeDevice

# A device whose vendor library cannot be built here (missing system packages) is skipped, not failed
pytest.importorskip("pysdrlib.rtl_sdr", exc_type=ImportError)

from pysdrlib import units
from pysdrlib import err
from pysdrlib.rtl_sdr import Device as RTLSDR

config = RTLSDR.CAPS


@pytest.fixture
def spec():
    return BY_NAME["rtl_sdr"]


def calls(sdr, name):
    return sdr.device.of(name)


def test_a_flush_waits_for_the_streams_own_transfers(sdr):
    sdr.initialize(freq=100e6, rate=2.4e6)
    assert sdr.caps.retune_samples == RTLSDR.RETUNE_SAMPLES   # (not streaming yet: the most)
    sdr.device.transfer_samples = 24576   # (what the extension says of the stream it started)
    sdr.start_rx()
    assert sdr.caps.retune_samples == 2 * 24576


class TestSampleRate:
    def test_rates_in_the_gap_are_made_by_the_ddc_from_a_multiple(self, sdr):
        sdr.device.calls.clear()   # (what `open` asked for)
        assert sdr.set_rx_sample_rate(400_000) == 400_000
        assert sdr.set_rx_sample_rate(800_000) == 800_000
        assert calls(sdr, "set_sample_rate") == [(1_200_000,), (1_600_000,)]   # x3, x2: the first the tuner makes
        assert sdr.device.of("set_rx_buffer")[-1] == (int(type(sdr).BUFFER_SECONDS * 800_000),)

    def test_the_edges_are_valid(self, sdr):
        low, high = RTLSDR.SAMPLE_RATE_GAP
        assert sdr.set_rx_sample_rate(low) == low
        assert sdr.set_rx_sample_rate(high) == high

    def test_the_rate_the_hardware_settles_on_is_used(self, make_sdr, spec):
        spec.fake_returns["set_sample_rate"] = lambda v: v + 100
        try:
            sdr = make_sdr()
            sdr.open()
            with pytest.warns(Warning):
                assert sdr.set_rx_sample_rate(2_000_000) == 2_000_100
        finally:
            spec.fake_returns["set_sample_rate"] = lambda v: v


class TestGain:
    def test_stage_passes_db(self, sdr):
        assert sdr.set_rx_rf_gain(19.7) == 19.7
        assert calls(sdr, "set_rx_rf_gain") == [(19.7,)]

    def test_stage_is_clamped_with_a_warning(self, sdr):
        with pytest.warns(Warning):
            sdr.set_rx_rf_gain(config.stage("rx", "RF").max + 10)
        assert calls(sdr, "set_rx_rf_gain")[-1] == (float(config.stage("rx", "RF").max),)

    def test_total_gain_is_the_tuner_gain(self, sdr):
        assert sdr.set_rx_gain() is not None and sdr.get_rx_gain_db() == config.stage("rx", "RF").default and sdr.get_rx_gains_db() == {"RF": config.stage("rx", "RF").default}
        assert sdr.set_rx_gain(units.dB(40)) is not None and sdr.get_rx_gain_db() == 40 and sdr.get_rx_gains_db() == {"RF": 40}
        assert calls(sdr, "set_rx_rf_gain")[-1] == (40.0,)

    def test_agc(self, sdr):
        sdr.set_agc(True)
        sdr.set_agc(0)
        assert calls(sdr, "set_agc") == [(True,), (False,)]


class TestControls:
    def test_bias_t(self, sdr):
        sdr.set_bias_t(1)
        assert calls(sdr, "set_bias_t") == [(True,)]

    def test_frequency_correction(self, sdr):
        sdr.set_freq_correction(-12.0)
        assert calls(sdr, "set_freq_correction") == [(-12,)]


class TestOpen:
    def test_by_index_or_serial(self, spec, monkeypatch):
        from types import SimpleNamespace
        opened = []
        dongle = lambda: FakeDevice(spec.fake_returns, spec.device_class.SAMPLE_FORMAT)
        native = SimpleNamespace(open=lambda i: opened.append(("index", i)) or dongle(),
                                 open_by_serial=lambda s: opened.append(("serial", s)) or dongle())
        monkeypatch.setattr(spec.device_module, "lib", SimpleNamespace(rtl_sdr=native, err=spec.lib.err))
        spec.device_class().open(index=2)
        spec.device_class().open(serial_number="00000001")
        assert opened == [("index", 2), ("serial", "00000001")]

    def test_a_dongle_that_cannot_be_opened_is_no_device(self, make_sdr, spec):
        from pysdrlib import err
        sdr = make_sdr(open_error=spec.lib.err.OPEN_FAILED("no permission"))
        with pytest.raises(err.NoDevice, match="permission"):
            sdr.open()


class TestGainMode:
    """`get_rx_gain_mode` says what the tuner is doing, however it was told"""

    def test_setting_a_gain_ends_automatic_gain(self, sdr):
        sdr.set_rx_gain_mode("agc")
        sdr.set_rx_gain(units.dB(20))
        assert sdr.get_rx_gain_mode() == "manual"

    def test_set_agc_is_the_gain_mode(self, sdr):
        sdr.set_agc(True)
        assert sdr.get_rx_gain_mode() == "agc"
        sdr.set_agc(False)
        assert sdr.get_rx_gain_mode() == "manual" and calls(sdr, "set_agc") == [(True,), (False,)]


def test_the_stage_setter_takes_a_channel(sdr):
    assert sdr.set_rx_rf_gain(20, channel=0) == 20
    with pytest.raises(err.InvalidValue):
        sdr.set_rx_rf_gain(20, channel=1)


class TestReopen:
    def test_the_dongle_gets_the_frequency_correction_again(self, sdr):
        sdr.set_freq_correction(20)
        sdr.close()
        sdr.open()
        assert calls(sdr, "set_freq_correction") == [(20,)] and sdr.get_freq_correction() == 20

    def test_none_set_none_sent(self, sdr):
        sdr.close()
        sdr.open()
        assert calls(sdr, "set_freq_correction") == []
