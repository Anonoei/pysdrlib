"""pysdrlib.controls: a radio's controls from its caps, shown and set"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import controls, err, units
from pysdrlib.sim.sim import Sim


class Biased(Sim):
    """A radio with a bias tee"""
    def _set_bias_t(self, bias):
        self.bias = bias


@pytest.fixture
def sdr():
    dev = Biased()
    dev.open()
    dev.initialize(freq=100e6, rate=1e6, rx_gain=0.5)
    yield dev
    dev.close()


def by_key(dev):
    return {c.key: c for c in controls.controls(dev)}


def test_the_controls_come_from_the_caps(sdr):
    found = by_key(sdr)
    assert float(found["gain"].value) == pytest.approx(0.5, abs=0.02) and found["gain:IF"].unit == "dB" and found["gain:IF"].max == 40
    assert found["set:bias_t"].kind == "bool" and found["set:bias_t"].label == "Bias-T"
    assert found["dc"].value is False and "choices" not in found["gain"].json()


def test_apply_takes_text(sdr):
    assert controls.apply(sdr, "set:bias_t", "on") is True and sdr.bias is True
    assert controls.apply(sdr, "set:bias_t", "off") is False and sdr.bias is False
    assert by_key(sdr)["set:bias_t"].value is False
    controls.apply(sdr, "gain:IF", "20dB")
    assert sdr.get_rx_gain_db("IF") == 20
    controls.apply(sdr, "gain", "10dB")
    assert sdr.get_rx_gain_db() == pytest.approx(10)
    assert controls.apply(sdr, "dc", "yes") is True and sdr.dc_correction
    controls.apply(sdr, "ppm", "1.5")
    assert sdr.get_freq_correction() == 1.5


def test_what_is_refused(sdr):
    with pytest.raises(ValueError, match="no control"):
        controls.apply(sdr, "volume", 3)
    with pytest.raises(ValueError, match="no setting"):
        controls.apply(sdr, "set:nothing", 1)
    with pytest.raises(err.InvalidValue, match="on or off"):
        sdr.set_setting("bias_t", "maybe")


def test_antenna_auto_or_a_port(sdr):
    from pysdrlib.base.caps import Chain, Range
    assert "antenna" not in by_key(sdr)   # one port: nothing to choose
    sdr.caps.antennas = {"rx": ["A", "B"], "tx": []}
    sdr._set_antenna = lambda *a, **k: None
    sdr.caps.chains = [Chain(port="A", optimal=[Range(400e6, 500e6)]), Chain(port="B", optimal=[Range(50e6, 150e6)])]
    sdr.set_rx_freq(100e6)
    found = by_key(sdr)["antenna"]
    assert found.choices == ("auto", "A", "B") and found.value == "B"
    assert controls.apply(sdr, "antenna", "A") == "A"
    sdr.set_rx_freq(100e6)
    assert sdr.get_rx_antenna() == "A"   # named: kept
    assert controls.apply(sdr, "antenna", "auto") == "B"


def test_show_and_label():
    assert [controls.show(v) for v in (None, True, 2.50, "x")] == ["", "on", "2.5", "x"]
    assert controls.label("dc_offset_auto") == "DC offset auto"


def test_spectrum_inversion_conjugates_a_mirrored_spectrum():
    def peak(x):   # the tone's frequency, from where the spectrum peaks
        return np.fft.fftfreq(len(x), 1 / 1e6)[np.argmax(np.abs(np.fft.fft(x)))]
    with Biased(tones=[(100e3, -20)], noise=-90, realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=0.5)
        assert "spectrum_inversion" not in by_key(sdr)
        sdr.set_rx_chain(0, lo=10e9, invert=True)
        assert by_key(sdr)["spectrum_inversion"].value is False and sdr.get_rx_context().inverted
        sdr.start_rx()
        assert peak(sdr.read(4000)) == pytest.approx(100e3, abs=500)
        controls.apply(sdr, "spectrum_inversion", "on")
        assert peak(sdr.read(4000)) == pytest.approx(-100e3, abs=500)
        ctx = sdr.get_rx_context()
        assert ctx.undone and not ctx.inverted
        sdr.stop_rx()
