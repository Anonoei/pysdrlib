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
    assert found.choices == ("auto", "A", "B") and found.value == "auto" and sdr.get_rx_antenna() == "B"   # (auto: the port is in use)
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


def test_a_control_says_where_it_is_shown_and_when_it_is_used(sdr):
    found = by_key(sdr)
    assert all(c.group in controls.GROUPS for c in found.values())
    assert (found["gain"].group, found["gain"].advanced, found["gain"].when) == ("Gain", False, ("gain_mode", "manual"))
    stage = next(c for k, c in found.items() if k.startswith("gain:"))
    assert (stage.group, stage.advanced, stage.when) == ("Gain", True, ("gain_mode", "manual"))
    assert (found["gain_mode"].group, found["gain_mode"].when) == ("Gain", None)
    assert (found["dc"].group, found["dc"].advanced) == ("Corrections", True)
    assert (found["set:bias_t"].group, found["set:bias_t"].advanced) == ("Radio", False)
    assert found["gain"].json()["when"] == ("gain_mode", "manual") and found["dc"].json()["group"] == "Corrections"


def test_the_ddc_settings_are_a_group_that_follows_the_ddc():
    with pysdrlib.open("sim", realtime=False) as dev:
        found = by_key(dev)
        ddc = {k: c for k, c in found.items() if k.startswith("set:ddc")}
        if not ddc:
            pytest.skip("this radio has no DDC")
        assert {c.group for c in ddc.values()} == {"DDC"}
        assert found["set:ddc_bandwidth"].when == ("set:ddc", True) and found["set:ddc"].when is None
        assert found["set:ddc"].label == "DDC"


def test_the_settings_a_server_sends_keep_their_place(sdr):
    from pysdrlib.base import caps
    back = caps.from_json(sdr.caps.json()) if hasattr(caps, "from_json") else None
    if back is None:
        pytest.skip("no from_json")
    for name, setting in sdr.caps.settings.items():
        assert (back.settings[name].group, back.settings[name].advanced, back.settings[name].when) == \
            (setting.group, setting.advanced, setting.when)


def test_apply_noted_says_what_the_radio_made_of_a_number(sdr, monkeypatch):
    answers = iter([1.75e6, 1.51e6, units.dB(14.0)])
    monkeypatch.setattr(controls, "apply", lambda dev, key, value, channel=0: next(answers))
    assert controls.apply_noted(sdr, "bandwidth", "1.5M")[1] == "asked 1.5 MHz, got 1.75 MHz"
    assert controls.apply_noted(sdr, "bandwidth", "1.5M")[1] is None   # (within 2%)
    assert controls.apply_noted(sdr, "gain", units.dB(16))[1] == "asked 16 dB, got 14 dB"


def test_apply_noted_has_no_note_for_what_is_not_a_number_of_a_unit(sdr):
    for key, value in (("ppm", "0"), ("gain", "auto-clip"), ("gain", "0.5"), ("gain_mode", "manual")):
        assert controls.apply_noted(sdr, key, value)[1] is None


def test_the_tracking_headroom_is_read_back_and_kept_across_a_mode_change(sdr):
    assert sdr.get_rx_gain_headroom() is None and by_key(sdr)["headroom_db"].value is None
    assert by_key(sdr)["headroom_db"].when == ("gain_mode", "track", "track-clip")
    assert controls.apply(sdr, "headroom_db", "3dB") == 3.0 and sdr.get_rx_gain_headroom() == 3.0
    controls.apply(sdr, "gain_mode", "track")   # (the mode is set with the headroom it had)
    assert sdr._trackers[0].headroom_db == 3.0
    controls.apply(sdr, "gain", "track-clip")
    assert sdr.get_rx_gain_mode() == "track-clip" and sdr._trackers[0].headroom_db == 3.0
    controls.apply(sdr, "headroom_db", 0)
    assert sdr._trackers[0].headroom_db == 0.0
    controls.apply(sdr, "gain_mode", "manual")
    assert sdr.get_rx_gain_headroom() == 0.0   # (kept for the next time)
    controls.apply(sdr, "headroom_db", "")
    assert sdr.get_rx_gain_headroom() is None
    with pytest.raises(err.InvalidValue):
        controls.apply(sdr, "headroom_db", -1)


def test_a_mode_set_with_a_headroom_remembers_it(sdr):
    sdr.set_rx_gain_mode("track", headroom_db=4)
    sdr.set_rx_gain_mode("manual")
    assert sdr.get_rx_gain_headroom() == 4.0


def test_the_antenna_says_whether_it_is_auto(sdr):
    sdr.caps.antennas = {"rx": ["A", "B"], "tx": []}
    sdr._set_antenna = lambda *a, **k: None
    assert sdr.is_rx_antenna_auto() and by_key(sdr)["antenna"].value == "auto"
    sdr.set_rx_antenna("B")
    assert not sdr.is_rx_antenna_auto() and by_key(sdr)["antenna"].value == "B"
    sdr.set_rx_antenna("auto")
    assert sdr.is_rx_antenna_auto()
