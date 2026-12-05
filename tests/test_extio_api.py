"""RX888's own Python behaviour over a fake driver. What every device does is in test_device_contract.py."""
import pytest

from devices import BY_NAME

# A device whose vendor library cannot be built here (missing system packages) is skipped, not failed
pytest.importorskip("pysdrlib.extio", exc_type=ImportError)

from pysdrlib import units
from pysdrlib import err
from pysdrlib.extio import Device as RX888

config = RX888.CAPS


@pytest.fixture
def spec():
    return BY_NAME["extio"]


def calls(sdr, name):
    return sdr.device.of(name)


class TestOpen:
    def test_open_puts_the_reported_defaults_on_the_radio(self, sdr):
        """Untuned, the RX888 has no input selected and its ADC idle: a stream started straight after open got nothing"""
        assert calls(sdr, "set_sample_rate") == [(float(config.default_rate),)]
        assert calls(sdr, "set_freq") == [(config.default_freq,)]
        assert sdr.get_rx_freq() == config.default_freq and sdr.get_rx_sample_rate() == config.default_rate

    def test_tuning_that_fails_at_open_closes_the_radio(self, make_sdr, monkeypatch):
        sdr = make_sdr()
        opened = []
        real_open = sdr_lib(sdr).extio.open
        def open_then_fail():
            device = real_open()
            opened.append(device)
            def fail(*a):
                raise RuntimeError("tuner said no")
            device.set_freq = fail
            return device
        monkeypatch.setattr(sdr_lib(sdr).extio, "open", open_then_fail)
        with pytest.raises(RuntimeError, match="tuner said no"):
            sdr.open()
        assert "close" in opened[0].names() and not sdr.state["open"]


def sdr_lib(sdr):
    import sys
    return sys.modules[type(sdr).__module__].lib


class TestSampleRate:
    def test_a_supported_rate_is_kept(self, sdr):
        assert sdr.set_rx_sample_rate(16e6) == 16e6

    def test_an_unsupported_rate_snaps_to_the_nearest_with_a_warning(self, sdr):
        with pytest.warns(Warning):
            assert sdr.set_rx_sample_rate(5e6) == 4e6
        assert sdr.get_rx_sample_rate() == 4e6
        assert sdr.device.of("set_rx_buffer")[-1] == (int(type(sdr).BUFFER_SECONDS * 4e6),)   # sized for the rate it got


class TestGain:
    def test_stage_setters_pass_db(self, sdr):
        assert sdr.set_rx_rf_gain(-10) == -10
        assert sdr.set_rx_if_gain(12.5) == 12.5
        assert calls(sdr, "set_rx_rf_gain") == [(-10.0,)]
        assert calls(sdr, "set_rx_if_gain") == [(12.5,)]

    def test_stage_is_clamped_with_a_warning(self, sdr):
        with pytest.warns(Warning):
            sdr.set_rx_if_gain(config.stage("rx", "IF").max + 10)
        assert calls(sdr, "set_rx_if_gain")[-1] == (float(config.stage("rx", "IF").max),)

    def test_default_total_gain(self, sdr):
        assert sdr.set_rx_gain() is not None and sdr.get_rx_gain_db() == 0 and sdr.get_rx_gains_db() == {"RF": 0, "IF": 0}

    def test_total_gain_fills_the_if_stage_then_the_rf_stage(self, sdr):
        sdr.set_rx_gain(units.dB(config.stage("rx", "IF").max + 5))
        assert calls(sdr, "set_rx_if_gain")[-1] == (float(config.stage("rx", "IF").max),)
        assert calls(sdr, "set_rx_rf_gain")[-1] == (5.0,)

    def test_total_gain_below_the_if_range_attenuates(self, sdr):
        sdr.set_rx_gain(units.dB(config.stage("rx", "IF").min - 3))
        assert calls(sdr, "set_rx_if_gain")[-1] == (float(config.stage("rx", "IF").min),)
        assert calls(sdr, "set_rx_rf_gain")[-1] == (-3.0,)


class TestAdcControls:
    def test_bias_t_applies_to_the_active_input(self, sdr):
        sdr.set_bias_t(True)
        assert calls(sdr, "set_bias_t") == [(True,)]

    @pytest.mark.parametrize("setter,driver", [("set_dither", "set_dither"), ("set_random", "set_random"), ("set_pga", "set_pga")])
    def test_toggles(self, sdr, setter, driver):
        getattr(sdr, setter)(1)
        assert calls(sdr, driver) == [(True,)]


class TestReportedGain:
    """The driver snaps to the active input's steps: what it set is what is returned and reported"""

    def hf_and_vhf(self, sdr):
        """An RF stage that stops at 0 dB on HF (the attenuator) and reaches 49.6 on VHF; no IF stage on HF"""
        device = sdr.device
        def rf(gain):
            return min(gain, 49.6 if device.is_vhf else 0.0)
        def set_freq(freq):
            device.is_vhf = freq > 32e6
        device._returns.update(set_rx_rf_gain=rf, set_rx_if_gain=lambda g: g if device.is_vhf else None)
        device.set_freq = set_freq

    def test_a_snapped_gain_is_the_one_reported(self, sdr):
        self.hf_and_vhf(sdr)
        assert sdr.set_rx_rf_gain(30) == 0
        assert sdr.set_rx_if_gain(10, channel=0) == 0
        assert sdr.get_rx_gains_db() == {"RF": 0, "IF": 0}

    def test_the_other_inputs_steps_are_reported_after_a_retune(self, sdr):
        self.hf_and_vhf(sdr)
        sdr.set_rx_rf_gain(30)
        sdr.set_rx_if_gain(10)
        sdr.set_rx_freq(100e6)
        assert sdr.get_rx_gains_db() == {"RF": 30, "IF": 10}
        sdr.set_rx_freq(7e6)
        assert sdr.get_rx_gains_db() == {"RF": 0, "IF": 0}


@pytest.mark.parametrize("stage", ["rf", "if"])
def test_the_stage_setters_take_a_channel(sdr, stage):
    assert getattr(sdr, f"set_rx_{stage}_gain")(5, channel=0) == 5
    with pytest.raises(err.InvalidValue):
        getattr(sdr, f"set_rx_{stage}_gain")(5, channel=1)
