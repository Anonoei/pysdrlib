"""What would otherwise take knowing the radio, said by `caps` and the getters"""
import dataclasses

import pytest

import pysdrlib
from pysdrlib import choose, err
from pysdrlib.sim import Sim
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


def accepts(sdr, ranges, direction="rx"):
    """The setter takes the ends of each range and refuses just past them"""
    tune = sdr.set_rx_freq if direction == "rx" else sdr.set_tx_freq
    for r in ranges:
        tune(r.lo)
        tune(r.hi)
    for f in (ranges[0].lo - 1e3, ranges[-1].hi + 1e3):
        with pytest.raises(ValueError):   # (err.InvalidValue is one)
            tune(f)


def test_the_range_of_frequencies_is_what_the_setters_take():
    with pysdrlib.open("sim", transmit=True) as sdr:
        sdr.initialize(rate=1e6)
        assert [(r.lo, r.hi) for r in sdr.get_rx_freq_range()] == [(sdr.caps.freq[0].lo, sdr.caps.freq[-1].hi)]
        accepts(sdr, sdr.get_rx_freq_range())
        accepts(sdr, sdr.get_tx_freq_range(), "tx")


def test_the_range_follows_a_converter_and_an_offset():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e6)
        lo, hi = sdr.caps.freq[0].lo, sdr.caps.freq[-1].hi
        sdr.set_chains([pysdrlib.Chain(lo=9.75e9, name="lnb")])
        (r,) = sdr.get_rx_freq_range()
        assert (r.lo, r.hi) == (lo + 9.75e9, hi + 9.75e9)
        accepts(sdr, [r])


    class Narrow(Sim):   # (rates below 2 MS/s are a DDC's, which an offset needs)
        CAPS = dataclasses.replace(Sim.CAPS, rates=[pysdrlib.Range(2e6, 20e6)], default_rate=2e6,
                                   freq=[pysdrlib.Range(1e6, 6e9)])

    sdr = Narrow(realtime=False)
    sdr.open()
    sdr.initialize(freq=100e6, rate=250e3)
    sdr.set_rx_offset(3e5)
    (r,) = sdr.get_rx_freq_range()
    assert (r.lo, r.hi) == (1e6 + 3e5, 6e9 + 3e5)
    accepts(sdr, [r])
    sdr.close()


def test_a_receiver_has_no_transmit_range():
    with pysdrlib.open("sim") as sdr:
        with pytest.raises(err.NotSupported):
            sdr.get_tx_freq_range()


def test_the_range_crosses_a_server():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        with pysdrlib.open(f"{server.endpoint}/sim") as sdr:
            local = pysdrlib.capabilities("sim").freq
            assert sdr.get_rx_freq_range() == [pysdrlib.Range(local[0].lo, local[-1].hi)]
