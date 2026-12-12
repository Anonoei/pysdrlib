"""What would otherwise take knowing the radio, said by `caps` and the getters"""
import pytest

import pysdrlib
from pysdrlib import choose, err
from pysdrlib.base import caps as _caps

from support.devices import BY_NAME


def test_full_duplex_per_driver(sdr, spec):
    assert sdr.caps.full_duplex == (spec.driver in ("b210", "bladerf"))
    assert sdr.caps.max_rate() <= max(r.hi for r in (sdr.caps.rx_rates or sdr.caps.rates))


def test_rate_limits():
    rtl = BY_NAME["rtl_sdr"].device_class().caps
    assert rtl.max_rate() == 2_560_000 and max(r.hi for r in rtl.rates) == 3_200_000
    two = _caps.Capabilities(driver="x", channels={"rx": 2, "tx": 0}, rates=[_caps.Range(1e6, 60e6)],
                             channel_rates={2: 30e6})
    assert (two.max_rate(1), two.max_rate(2)) == (60e6, 30e6)
    assert choose.granted(two, {"rate": 50e6, "channels": 2})["rate"] == 30e6
    assert choose.granted(two, {"rate": 50e6})["rate"] == 50e6
    back = _caps.from_json(two.json())
    assert back.channel_rates == {2: 30e6} and back.max_rate(2) == 30e6


def test_a_b210_says_its_ports_filter_and_two_channel_rate(make_sdr, spec):
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    assert sdr.caps.max_rate(2) == 30_720_000
    sdr.device._returns.update(get_rx_antenna=lambda c=0: "RX2", get_rx_bandwidth=lambda c=0: 56e6)
    assert sdr.get_rx_antenna() == "RX2" and sdr.get_rx_bandwidth() == 56e6 and sdr.get_rx_context().port == "RX2"
    sdr.set_rx_antenna("TX/RX")
    assert sdr.get_rx_antenna() == "TX/RX"
    sdr.close()
    assert sdr.get_rx_bandwidth() is None


def test_initialize_says_what_it_set(sdr, spec):
    context = sdr.initialize(freq=spec.caps.default_freq, rate=spec.rate)
    assert (context.freq, context.rate) == (sdr.get_rx_freq(), sdr.get_rx_sample_rate())
    assert context.gains == sdr.get_rx_gains_db()


def test_initialize_over_a_server():
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        sdr = pysdrlib.device("remote", server.endpoint, "sim")
        sdr.open()
        try:
            context = sdr.initialize(freq=100e6, rate=2e6)
            assert (context.freq, context.rate) == (100e6, 2e6)
        finally:
            sdr.close()


def test_a_sweep_with_an_offset_reaches_the_ends_of_the_range():
    """`f` is tunable and `f + offset` is not: the offset goes the other way, and each step is still at `f`"""
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(rate=1e6)
        top, bottom = sdr.caps.freq[-1].hi, sdr.caps.freq[0].lo
        got = list(sdr.sweep([top, bottom + 50e3, bottom], count=64, offset=200e3, timeout=2.0, meta=True))
        assert [f for f, _, _ in got] == [top, bottom + 50e3, bottom]
        assert [m.freq for _, _, m in got] == pytest.approx([top, bottom + 50e3, bottom])
        with pytest.raises(err.InvalidValue):
            list(sdr.sweep([top + 1e6], count=64, offset=200e3, timeout=2.0))
