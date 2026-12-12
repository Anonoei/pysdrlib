"""Limits that depend on the unit or the frequency: `caps` has the ones that hold where the radio is now"""
import pytest

from support.devices import BY_NAME, FakeDevice
from pysdrlib import units

# The RX-888's two inputs: (HF attenuator, HF VGA), (tuner RF, tuner IF) [dB]
HF = {"RF": (-31.5, -20.0, -10.0, 0.0), "IF": (-25.0, 0.0, 33.0)}
VHF = {"RF": (0.0, 20.0, 49.6), "IF": (-4.7, 10.0, 40.8)}


def opened(make_sdr, returns):
    sdr = make_sdr()
    sdr.open()
    sdr.device._returns.update(returns)
    sdr._forget_caps()
    return sdr


@pytest.fixture
def spec(request):
    return BY_NAME[request.param]


@pytest.mark.parametrize("spec", ["extio"], indirect=True)
def test_rx888_gain_ranges_are_the_active_inputs(make_sdr):
    sdr = make_sdr()
    sdr.open()
    dev = sdr.device
    now = {"steps": HF}
    nearest = lambda stage: lambda v: min(now["steps"][stage], key=lambda s: abs(s - v))
    dev._returns.update(rx_gain_steps=lambda stage: list(now["steps"][stage]), set_rx_rf_gain=nearest("RF"),
                        set_rx_if_gain=nearest("IF"))
    dev.set_freq = lambda f: (now.update(steps=VHF if f > 32e6 else HF), setattr(dev, "is_vhf", f > 32e6))
    sdr._forget_caps()
    assert sdr.caps.gain_follows_freq
    assert (sdr.caps.gain_range("rx").lo, sdr.caps.gain_range("rx").hi) == (-56.5, 33.0)
    assert sdr.set_rx_gain(1.0) == 1.0 and sdr.get_rx_gain_db() == 33.0
    sdr.set_rx_freq(100e6)
    assert sdr.caps.gain_range("rx").hi == pytest.approx(90.4)
    assert sdr.get_rx_gains_db() == {"RF": 0.0, "IF": 40.8}     # what was asked (33 dB of IF), as this input has it
    sdr.set_rx_freq(7e6)
    assert sdr.get_rx_gains_db() == {"RF": 0.0, "IF": 33.0}


@pytest.mark.parametrize("spec", ["bladerf"], indirect=True)
def test_bladerf_gain_is_held_to_the_bands_range_and_reported(make_sdr):
    band = {"range": (1.0, 77.0, 1.0)}
    sdr = opened(make_sdr, {"rx_gain_stage_range": lambda stage, ch: band["range"],
                            "set_rx_freq": lambda f, ch: band.update(range=(-10.0, 62.0, 1.0) if f > 4e9 else (1.0, 77.0, 1.0))})
    sdr.set_rx_freq(100e6)
    assert sdr.set_rx_gain(0.0) == 0.0 and sdr.get_rx_gain_db() == 1
    sdr.set_rx_gain(units.dB(70))
    sdr.set_rx_freq(5e9)
    assert sdr.get_rx_gain_db() == 62 and sdr.device.of("set_rx_gain_stage")[-1][1] == 62
    assert sdr.set_rx_gain(1.0) == 1.0 and sdr.get_rx_gain_db() == 62
    sdr.set_rx_freq(100e6)
    assert sdr.get_rx_gain_db() == 62                       # the 62 asked for at 5 GHz stays


@pytest.mark.parametrize("spec", ["rtl_sdr"], indirect=True)
@pytest.mark.parametrize("product, lowest", [("Blog V4", 500_000), ("Blog V4L", 500_000), ("RTL2838UHIDIR", 24_000_000)])
def test_an_upconverting_rtl_sdr_tunes_hf(make_sdr, spec, product, lowest):
    maker = "Realtek" if product.startswith("RTL") else "RTLSDRBlog"
    sdr = opened(make_sdr, {"usb_strings": lambda: (maker, product, "1")})
    assert sdr.caps.freq[0].lo == lowest
    if lowest < 7e6:
        assert sdr.set_rx_freq(7.1e6) == 7.1e6 and spec.freqs(sdr)[-1] == 7_100_000
